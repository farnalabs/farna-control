import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'

const getMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/client', () => ({
  api: { GET: (...args: unknown[]) => getMock(...args) },
}))

import SourceForgeTargetPicker from '../../components/onboarding/SourceForgeTargetPicker.vue'
import AppSelect from '../../components/shared/AppSelect.vue'

// Every test mounts the picker and may start repository, branch or pull-request
// reads; tear wrappers down after each test so pending requests cannot settle
// into a later spec in the same worker.
enableAutoUnmount(afterEach)

const CONNECTOR_ID = 'conn-1'

function repoItem(over: Record<string, unknown> = {}) {
  return { id: 1, name: 'octo/repo', url: 'https://github.com/octo/repo', default_branch: 'develop', ...over }
}

function listResponse(provider: string, items: Array<Record<string, unknown>>) {
  return { data: { provider, items, next_cursor: null, limit: 100 }, error: undefined, response: { status: 200 } }
}

function errorResponse(status: number, detail: string) {
  return { data: undefined, error: { detail }, response: { status } }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

async function settle() {
  await nextTick()
  await flushPromises()
  await nextTick()
  await flushPromises()
  await nextTick()
}

function selectComponent(wrapper: ReturnType<typeof mount>, inputId: string) {
  const match = wrapper.findAllComponents(AppSelect).find(component => component.props('inputId') === inputId)
  if (!match) throw new Error(`AppSelect ${inputId} not found`)
  return match
}

function mountPicker(props: Record<string, unknown> = {}) {
  return mount(SourceForgeTargetPicker, {
    props: {
      connectorId: CONNECTOR_ID,
      provider: 'github',
      goal: 'find_bug',
      ...props,
    },
  })
}

function standardApi(options: {
  repositories?: unknown
  branches?: unknown
  pullRequests?: unknown
} = {}) {
  getMock.mockImplementation(async (url: string) => {
    if (url.endsWith('/code-source/repositories')) {
      return options.repositories ?? listResponse('github', [repoItem()])
    }
    if (url.endsWith('/code-source/branches')) {
      return options.branches ?? listResponse('github', [
        { name: 'develop', commit_sha: 'a' },
        { name: 'main', commit_sha: 'b' },
      ])
    }
    if (url.endsWith('/code-source/pull-requests')) {
      return options.pullRequests ?? listResponse('github', [
        { number: 7, title: 'Fix bug', target_branch: 'main', source_branch: 'feature' },
      ])
    }
    return { data: null, error: undefined, response: { status: 200 } }
  })
}

beforeEach(() => {
  getMock.mockReset()
})

describe('SourceForgeTargetPicker', () => {
  it('lists repositories, selects the default branch and emits owner/repository/ref', async () => {
    standardApi()
    const wrapper = mountPicker()
    await settle()

    expect(getMock).toHaveBeenCalledWith(
      '/api/v1/connectors/{connector_id}/code-source/repositories',
      { params: { path: { connector_id: CONNECTOR_ID }, query: { limit: 100 } } },
    )
    expect(wrapper.find('[data-testid="first-run-wizard-source-repository"]').exists()).toBe(true)

    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()

    expect(getMock).toHaveBeenCalledWith(
      '/api/v1/connectors/{connector_id}/code-source/branches',
      { params: { path: { connector_id: CONNECTOR_ID }, query: { repository: 'repo', limit: 100, owner: 'octo' } } },
    )
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'develop', pullRequestNumber: null },
    ])

    selectComponent(wrapper, 'first-run-wizard-source-ref').vm.$emit('update:modelValue', 'main')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: null },
    ])
  })

  it('uses native GitLab terminology and project paths without a separate owner', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('gitlab', [{ id: 9, name: 'group/sub/project', default_branch: 'main' }])
      if (url.endsWith('/branches')) return listResponse('gitlab', [{ name: 'main', commit_sha: 'c' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker({ provider: 'gitlab' })
    await settle()

    expect(wrapper.text()).toContain('Choose the project')
    expect(wrapper.text()).toContain('Project')
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(getMock).toHaveBeenCalledWith(
      '/api/v1/connectors/{connector_id}/code-source/branches',
      { params: { path: { connector_id: CONNECTOR_ID }, query: { repository: 'group/sub/project', limit: 100 } } },
    )
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: null, repository: 'group/sub/project', ref: 'main', pullRequestNumber: null },
    ])
  })

  it('uses the descriptor terminology prop over the provider default', async () => {
    standardApi({
      pullRequests: listResponse('github', [{ number: 7, title: 'Fix bug', target_branch: 'main' }]),
    })
    const wrapper = mountPicker({
      goal: 'review_pr',
      terminology: { repository: 'project', pull_request: 'merge request', review: 'approval' },
    })
    await settle()

    expect(wrapper.text()).toContain('Choose the project')
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.text()).toContain('Merge request')
  })

  it('never emits a complete review target when the declared capabilities lack review support', async () => {
    standardApi({
      pullRequests: listResponse('github', [{ number: 7, title: 'Fix bug', target_branch: 'main' }]),
    })
    const wrapper = mountPicker({
      goal: 'review_pr',
      capabilities: ['list_repositories', 'list_branches', 'list_pull_requests', 'get_pull_request'],
    })
    await settle()

    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-request"]').exists()).toBe(false)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
  })

  it('requires a workspace context before listing Bitbucket repositories', async () => {
    standardApi({ repositories: listResponse('bitbucket', [{ id: 'bt', name: 'team/app', default_branch: 'master' }]) })
    const wrapper = mountPicker({ provider: 'bitbucket' })
    await settle()

    expect(getMock).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="first-run-wizard-source-owner-context"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-source-owner-context"]').setValue('team')
    await wrapper.find('[data-testid="first-run-wizard-source-load-repositories"]').trigger('click')
    await settle()

    expect(getMock).toHaveBeenCalledWith(
      '/api/v1/connectors/{connector_id}/code-source/repositories',
      { params: { path: { connector_id: CONNECTOR_ID }, query: { limit: 100, owner: 'team' } } },
    )
  })

  it('shows typed missing-scope errors and the manual fallback', async () => {
    standardApi({ repositories: errorResponse(403, 'missing_scope: token lacks required scope') })
    const wrapper = mountPicker()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-repositories-error"]').text()).toContain('missing required scopes')
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()

    await wrapper.find('[data-testid="first-run-wizard-source-manual-owner"]').setValue('octo')
    await wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').setValue('repo')
    await wrapper.find('[data-testid="first-run-wizard-source-manual-ref"]').setValue('main')
    await nextTick()

    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: null },
    ])
  })

  it('shows a rate-limit error, a manual ref fallback and retries the branch list', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return errorResponse(429, 'rate_limited: slow down')
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-branches-error"]').text()).toContain('rate limiting')
    expect(wrapper.find('[data-testid="first-run-wizard-source-ref-input"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-source-ref-input"]').setValue('develop')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'develop', pullRequestNumber: null },
    ])

    await wrapper.find('[data-testid="first-run-wizard-source-branches-retry"]').trigger('click')
    await settle()
    expect(getMock.mock.calls.filter(call => String(call[0]).endsWith('/branches')).length).toBe(2)
  })

  it('shows an empty repository state with a manual fallback', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-repositories-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-repositories-manual"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-source-repositories-manual"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').exists()).toBe(true)
  })

  it('shows an empty branch state with a manual ref input', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return listResponse('github', [])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-branches-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-ref-input"]').exists()).toBe(true)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'develop', pullRequestNumber: null },
    ])
  })

  it('loads pull requests when the goal switches to review with a repository already selected', async () => {
    standardApi()
    const wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(getMock.mock.calls.some(call => String(call[0]).endsWith('/pull-requests'))).toBe(false)

    await wrapper.setProps({ goal: 'review_pr' })
    await settle()

    expect(getMock).toHaveBeenCalledWith(
      '/api/v1/connectors/{connector_id}/code-source/pull-requests',
      { params: { path: { connector_id: CONNECTOR_ID }, query: { repository: 'repo', limit: 100, owner: 'octo' } } },
    )
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-request"]').exists()).toBe(true)
    selectComponent(wrapper, 'first-run-wizard-source-pull-request').vm.$emit('update:modelValue', '7')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: '7' },
    ])
  })

  it('clears pull request state when the goal stops using pull requests and reloads when it returns', async () => {
    standardApi()
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-pull-request').vm.$emit('update:modelValue', '7')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: '7' },
    ])

    await wrapper.setProps({ goal: 'find_bug' })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-request"]').exists()).toBe(false)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: null },
    ])

    const callsBefore = getMock.mock.calls.filter(call => String(call[0]).endsWith('/pull-requests')).length
    await wrapper.setProps({ goal: 'review_pr' })
    await settle()
    expect(getMock.mock.calls.filter(call => String(call[0]).endsWith('/pull-requests')).length).toBe(callsBefore + 1)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
  })

  it('does not request pull requests when the goal switches to review before a repository is selected', async () => {
    standardApi()
    const wrapper = mountPicker()
    await settle()

    await wrapper.setProps({ goal: 'review_pr' })
    await settle()

    expect(getMock.mock.calls.some(call => String(call[0]).endsWith('/pull-requests'))).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-request"]').exists()).toBe(false)
  })

  it('does not fetch pull requests when the goal switches to review in manual mode', async () => {
    standardApi()
    const wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    expect(getMock.mock.calls.some(call => String(call[0]).endsWith('/pull-requests'))).toBe(false)

    await wrapper.setProps({ goal: 'review_pr' })
    await settle()

    expect(getMock.mock.calls.some(call => String(call[0]).endsWith('/pull-requests'))).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-request"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-manual-pr"]').exists()).toBe(true)
  })

  it('loads pull requests when returning to pick mode after switching to review in manual mode', async () => {
    standardApi()
    const wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    await wrapper.setProps({ goal: 'review_pr' })
    await settle()
    expect(getMock.mock.calls.some(call => String(call[0]).endsWith('/pull-requests'))).toBe(false)

    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await settle()

    expect(getMock.mock.calls.filter(call => String(call[0]).endsWith('/pull-requests')).length).toBe(1)
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-request"]').exists()).toBe(true)
  })

  it('does not reload pull requests when returning to pick mode after they already loaded', async () => {
    standardApi()
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-pull-request').vm.$emit('update:modelValue', '7')
    await settle()
    expect(getMock.mock.calls.filter(call => String(call[0]).endsWith('/pull-requests')).length).toBe(1)

    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await settle()

    expect(getMock.mock.calls.filter(call => String(call[0]).endsWith('/pull-requests')).length).toBe(1)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: '7' },
    ])
  })

  it('does not start a second pull-request load when returning to pick mode while one is pending', async () => {
    const prPending = deferred<ReturnType<typeof listResponse>>()
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'develop', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) return prPending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await settle()

    expect(getMock.mock.calls.filter(call => String(call[0]).endsWith('/pull-requests')).length).toBe(1)
    prPending.resolve(listResponse('github', [{ number: 7, title: 'Fix bug', target_branch: 'main' }]))
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-request"]').exists()).toBe(true)
  })

  it('does not fetch pull requests when returning to pick mode with no selected repository', async () => {
    standardApi()
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await settle()

    expect(getMock.mock.calls.some(call => String(call[0]).endsWith('/pull-requests'))).toBe(false)
  })

  it('lists open pull requests for Review a PR and uses the PR target branch as ref', async () => {
    standardApi()
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()

    expect(getMock).toHaveBeenCalledWith(
      '/api/v1/connectors/{connector_id}/code-source/pull-requests',
      { params: { path: { connector_id: CONNECTOR_ID }, query: { repository: 'repo', limit: 100, owner: 'octo' } } },
    )
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
    selectComponent(wrapper, 'first-run-wizard-source-pull-request').vm.$emit('update:modelValue', '7')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: '7' },
    ])
  })

  it('preserves a selected pull request target branch when branches resolve later', async () => {
    const branchesPending = deferred<ReturnType<typeof listResponse>>()
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return branchesPending.promise
      if (url.endsWith('/pull-requests')) {
        return listResponse('github', [{ number: 7, title: 'Fix bug', target_branch: 'main', source_branch: 'feature' }])
      }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-pull-request').vm.$emit('update:modelValue', '7')
    await settle()

    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: '7' },
    ])

    branchesPending.resolve(listResponse('github', [
      { name: 'develop', commit_sha: 'a' },
      { name: 'main', commit_sha: 'b' },
    ]))
    await settle()

    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: '7' },
    ])
  })

  it('preserves a selected pull request target branch when the branch list fails later', async () => {
    const branchesPending = deferred<ReturnType<typeof listResponse>>()
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return branchesPending.promise
      if (url.endsWith('/pull-requests')) {
        return listResponse('github', [{ number: 7, title: 'Fix bug', target_branch: 'main', source_branch: 'feature' }])
      }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-pull-request').vm.$emit('update:modelValue', '7')
    await settle()

    branchesPending.reject(new Error('branches down'))
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-branches-error"]').exists()).toBe(true)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: '7' },
    ])
  })

  it('offers a manual owner/repository/PR-number fallback when the PR list fails or is empty', async () => {
    standardApi({ pullRequests: errorResponse(403, 'no_access: denied') })
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-requests-error"]').text()).toContain('cannot access')
    await wrapper.find('[data-testid="first-run-wizard-source-pull-requests-manual"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-manual-pr"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-source-manual-pr"]').setValue('42')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'develop', pullRequestNumber: '42' },
    ])
  })

  it('toggles manual entry for the branch/ref and prefills it from the picked target', async () => {
    standardApi()
    const wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-source-ref-manual-toggle"]').trigger('click')
    await nextTick()
    const refInput = wrapper.find('[data-testid="first-run-wizard-source-ref-input"]')
    expect(refInput.exists()).toBe(true)
    expect((refInput.element as HTMLInputElement).value).toBe('develop')

    await refInput.setValue('hotfix')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'hotfix', pullRequestNumber: null },
    ])
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').exists()).toBe(true)
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-ref"]').element as HTMLInputElement).value).toBe('hotfix')
  })

  it('recovers from a thrown repository listing failure with retry and manual entry', async () => {
    getMock.mockRejectedValueOnce(new Error('network down'))
    getMock.mockResolvedValueOnce(listResponse('github', [repoItem()]))
    const wrapper = mountPicker()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-repositories-error"]').text()).toContain('forge request failed')
    await wrapper.find('[data-testid="first-run-wizard-source-repositories-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-repositories-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-repository"]').exists()).toBe(true)
  })

  it('handles malformed repository items, invalid selection values and a missing default branch', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) {
        return listResponse('github', [
          { id: 1, name: null },
          { id: null, name: null },
          { id: 3, name: '   ' },
          { id: 4, name: 'octo/bare' },
        ])
      }
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'main', commit_sha: 'a' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker()
    await settle()
    const select = selectComponent(wrapper, 'first-run-wizard-source-repository')
    const options = select.props('options') as Array<{ label: string }>
    expect(options[0].label).toBe('1')
    expect(options[1].label).toBe('1')
    expect(options[2].label).toBe('   ')

    select.vm.$emit('update:modelValue', 'not-a-number')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
    select.vm.$emit('update:modelValue', '99')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
    select.vm.$emit('update:modelValue', '2')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])

    select.vm.$emit('update:modelValue', '3')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'bare', ref: 'main', pullRequestNumber: null },
    ])
  })

  it('falls back to a manual ref when the default branch is absent from the branch list', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem({ default_branch: 'trunk' })])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'main', commit_sha: 'a' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-ref-input"]').exists()).toBe(true)
    expect((wrapper.find('[data-testid="first-run-wizard-source-ref-input"]').element as HTMLInputElement).value).toBe('trunk')
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'trunk', pullRequestNumber: null },
    ])
  })

  it('uses the first branch when the repository has no default branch and tolerates missing items arrays', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return { data: { provider: 'github' }, error: undefined, response: { status: 200 } }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    let wrapper = mountPicker()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-repositories-empty"]').exists()).toBe(true)
    wrapper.unmount()

    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [{ id: 1, name: 'octo/repo' }])
      if (url.endsWith('/branches')) return { data: { provider: 'github' }, error: undefined, response: { status: 200 } }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-branches-empty"]').exists()).toBe(true)
    wrapper.unmount()

    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [{ id: 1, name: 'octo/repo' }])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'main', commit_sha: 'a' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: null },
    ])
  })

  it('recovers from thrown branch and pull-request listing failures', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) throw new Error('branches down')
      if (url.endsWith('/pull-requests')) throw new Error('prs down')
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-branches-error"]').text()).toContain('forge request failed')
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-requests-error"]').text()).toContain('forge request failed')
  })

  it('renders empty pull requests, handles missing titles and PR target branches outside the branch list', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem({ default_branch: null })])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'develop', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) return listResponse('github', [])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    let wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-requests-empty"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-source-pull-requests-manual"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-manual-pr"]').exists()).toBe(true)
    wrapper.unmount()

    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem({ default_branch: 'develop' })])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'develop', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) {
        return listResponse('github', [
          { number: 8, title: null, target_branch: 'release', source_branch: 'feature' },
          { number: null, title: 'No number' },
        ])
      }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    const prSelect = selectComponent(wrapper, 'first-run-wizard-source-pull-request')
    const prOptions = prSelect.props('options') as Array<{ value: string; label: string }>
    expect(prOptions).toEqual([{ value: '8', label: '#8' }])
    prSelect.vm.$emit('update:modelValue', '8')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-ref-input"]').exists()).toBe(true)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'release', pullRequestNumber: '8' },
    ])

    prSelect.vm.$emit('update:modelValue', '999')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'release', pullRequestNumber: '999' },
    ])
  })

  it('follows a manual PR fallback with owner, repository and PR number and tolerates a PR without a target branch', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'develop', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) return listResponse('github', [{ number: 9, title: 'Untargeted' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-pull-request').vm.$emit('update:modelValue', '9')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'develop', pullRequestNumber: '9' },
    ])
  })

  it('prefills the manual PR fallback from the selected repository when the PR list fails', async () => {
    standardApi({ pullRequests: errorResponse(403, 'no_access: denied') })
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-pull-requests-manual"]').trigger('click')
    await nextTick()
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-owner"]').element as HTMLInputElement).value).toBe('octo')
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').element as HTMLInputElement).value).toBe('repo')
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-ref"]').element as HTMLInputElement).value).toBe('develop')
  })

  it('supports GitLab manual entry without an owner and reloads repositories when switching back to pick mode', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('gitlab', [{ id: 1, name: 'group/project', default_branch: 'main' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker({ provider: 'gitlab' })
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-manual-owner"]').exists()).toBe(false)
    await wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').setValue('group/project')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: null, repository: 'group/project', ref: 'main', pullRequestNumber: null },
    ])
    await wrapper.find('[data-testid="first-run-wizard-source-manual-ref"]').setValue('')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
    await wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').setValue('')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await settle()
    expect(getMock.mock.calls.filter(call => String(call[0]).endsWith('/repositories')).length).toBe(1)
  })

  it('blocks a manual target with a missing owner for an owner-required provider and a review target with no PR', async () => {
    standardApi()
    let wrapper = mountPicker({ provider: 'azure_repos' })
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').setValue('repo')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
    await wrapper.find('[data-testid="first-run-wizard-source-manual-owner"]').setValue('project')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'project', repository: 'repo', ref: 'main', pullRequestNumber: null },
    ])
    wrapper.unmount()

    wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-manual-owner"]').setValue('octo')
    await wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').setValue('repo')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
    await wrapper.find('[data-testid="first-run-wizard-source-manual-pr"]').setValue('12')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: '12' },
    ])
  })

  it('ignores an empty Bitbucket workspace and reloads on connector change', async () => {
    standardApi({ repositories: listResponse('bitbucket', [{ id: 'bt', name: 'team/app', default_branch: 'main' }]) })
    const wrapper = mountPicker({ provider: 'bitbucket' })
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-owner-context"]').trigger('keyup.enter')
    await settle()
    expect(getMock).not.toHaveBeenCalled()

    await wrapper.setProps({ connectorId: 'conn-2' })
    await wrapper.find('[data-testid="first-run-wizard-source-owner-context"]').setValue('team')
    await wrapper.find('[data-testid="first-run-wizard-source-load-repositories"]').trigger('click')
    await settle()
    expect(getMock).toHaveBeenCalledWith(
      '/api/v1/connectors/{connector_id}/code-source/repositories',
      { params: { path: { connector_id: 'conn-2' }, query: { limit: 100, owner: 'team' } } },
    )
    await wrapper.setProps({ connectorId: 'conn-3' })
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-repository"]').exists()).toBe(false)
  })

  it('requires an owner in pick mode for an owner-required provider and prefills a null owner from manual entry', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [{ id: 1, name: 'bare', default_branch: 'main' }])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'main', commit_sha: 'a' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])

    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-owner"]').element as HTMLInputElement).value).toBe('')
    await wrapper.find('[data-testid="first-run-wizard-source-manual-owner"]').setValue('octo')
    await nextTick()
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'bare', ref: 'main', pullRequestNumber: null },
    ])
  })

  it('uses repository-specific fallbacks for the manual ref before branches resolve', async () => {
    const pending = deferred<ReturnType<typeof listResponse>>()
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem({ default_branch: null })])
      if (url.endsWith('/branches')) return pending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    let wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-ref"]').element as HTMLInputElement).value).toBe('main')
    wrapper.unmount()

    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem({ default_branch: 'develop' })])
      if (url.endsWith('/branches')) return new Promise(() => {})
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await nextTick()
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-ref"]').element as HTMLInputElement).value).toBe('develop')
    wrapper.unmount()
  })

  it('handles a branch error and thrown branch failure when the repository has no default branch', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [{ id: 1, name: 'octo/repo' }])
      if (url.endsWith('/branches')) return errorResponse(403, 'no_access: denied')
      return { data: null, error: undefined, response: { status: 200 } }
    })
    let wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect((wrapper.find('[data-testid="first-run-wizard-source-ref-input"]').element as HTMLInputElement).value).toBe('')
    wrapper.unmount()

    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [{ id: 1, name: 'octo/repo' }])
      if (url.endsWith('/branches')) throw new Error('branch throw')
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-branches-error"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('tolerates a pull-request response without an items array', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'develop', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) return { data: { provider: 'github' }, error: undefined, response: { status: 200 } }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-requests-empty"]').exists()).toBe(true)
  })

  it('ignores list responses and failures that arrive after unmount', async () => {
    const repoPending = deferred<ReturnType<typeof listResponse>>()
    getMock.mockImplementation(() => repoPending.promise)
    let wrapper = mountPicker()
    await settle()
    wrapper.unmount()
    repoPending.resolve(listResponse('github', []))
    await flushPromises()

    const repoReject = deferred<never>()
    getMock.mockImplementation(() => repoReject.promise)
    wrapper = mountPicker()
    await settle()
    wrapper.unmount()
    repoReject.reject(new Error('late repo failure'))
    await flushPromises()

    const branchPending = deferred<ReturnType<typeof listResponse>>()
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return branchPending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await nextTick()
    wrapper.unmount()
    branchPending.resolve(listResponse('github', [{ name: 'main', commit_sha: 'a' }]))
    await flushPromises()

    const branchReject = deferred<never>()
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return branchReject.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountPicker()
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await nextTick()
    wrapper.unmount()
    branchReject.reject(new Error('late branch failure'))
    await flushPromises()

    const prPending = deferred<ReturnType<typeof listResponse>>()
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'develop', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) return prPending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await nextTick()
    wrapper.unmount()
    prPending.resolve(listResponse('github', []))
    await flushPromises()

    const prReject = deferred<never>()
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [repoItem()])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'develop', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) return prReject.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountPicker({ goal: 'review_pr' })
    await settle()
    selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
    await nextTick()
    wrapper.unmount()
    prReject.reject(new Error('late pr failure'))
    await flushPromises()
  })

  it('keeps manual mode when the connector changes without reloading repositories', async () => {
    standardApi()
    const wrapper = mountPicker({
      initialTarget: { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: null },
    })
    await settle()
    await wrapper.setProps({ connectorId: 'conn-2' })
    await nextTick()
    expect(getMock).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').exists()).toBe(true)
  })

  it('restores an initial target in manual mode', async () => {
    standardApi()
    const wrapper = mountPicker({
      initialTarget: { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: null },
    })
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-manual-repository"]').exists()).toBe(true)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { owner: 'octo', repository: 'repo', ref: 'main', pullRequestNumber: null },
    ])
    expect(getMock).not.toHaveBeenCalled()

    await wrapper.find('[data-testid="first-run-wizard-source-repo-mode-toggle"]').trigger('click')
    await settle()
    expect(getMock).toHaveBeenCalledWith(
      '/api/v1/connectors/{connector_id}/code-source/repositories',
      { params: { path: { connector_id: CONNECTOR_ID }, query: { limit: 100, owner: 'octo' } } },
    )
  })
})
