import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick, ref } from 'vue'

const getMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/client', () => ({
  api: { GET: (...args: unknown[]) => getMock(...args) },
}))

import { useSourceForgeTargetPicker } from '../../composables/useSourceForgeTargetPicker'
import type { FirstRunGoal } from '../../stores/onboardingFirstRun'

function listResponse(provider: string, items: Array<Record<string, unknown>>) {
  return { data: { provider, items, next_cursor: null, limit: 100 }, error: undefined, response: { status: 200 } }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(res => {
    resolve = res
  })
  return { promise, resolve }
}

function makePicker(options: { goal?: () => FirstRunGoal } = {}) {
  return useSourceForgeTargetPicker({
    connectorId: () => 'conn-1',
    provider: () => 'github',
    goal: options.goal ?? (() => 'find_bug'),
    initialTarget: () => null,
    capabilities: () => [
      'list_repositories',
      'list_branches',
      'read_file',
      'list_files',
      'list_pull_requests',
      'get_pull_request',
      'create_branch',
      'push_branch',
      'create_pull_request',
      'post_pull_request_review',
    ],
  })
}

beforeEach(() => {
  getMock.mockReset()
})

describe('useSourceForgeTargetPicker', () => {
  it('returns early when branch or pull-request loads have no selected repository', async () => {
    const picker = makePicker()

    await picker.loadBranches()
    await picker.loadPullRequests()

    expect(getMock).not.toHaveBeenCalled()
  })

  it('does not request pull requests for a goal that does not use them', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'main', commit_sha: 'a' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const picker = makePicker()
    await picker.loadRepositories()
    picker.selectRepository('0')
    await flushPromises()
    const callsBefore = getMock.mock.calls.length

    await picker.loadPullRequests()

    expect(getMock.mock.calls.length).toBe(callsBefore)
    expect(getMock.mock.calls.some(call => String(call[0]).endsWith('/pull-requests'))).toBe(false)
  })

  it('keeps an already-active manual ref when entering manual mode again', () => {
    const picker = makePicker()
    picker.branchManual.value = true
    picker.manualSelectedRef.value = 'hotfix'

    picker.enterManualRef()

    expect(picker.manualSelectedRef.value).toBe('hotfix')
  })

  it('ignores an in-flight pull-request load after the goal clears pull requests', async () => {
    const goal = ref<FirstRunGoal>('review_pr')
    const pending = deferred<ReturnType<typeof listResponse>>()
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'main', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) return pending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const picker = makePicker({ goal: () => goal.value })
    await picker.loadRepositories()
    picker.selectRepository('0')
    await flushPromises()
    expect(picker.prLoading.value).toBe(true)

    goal.value = 'find_bug'
    await nextTick()
    expect(picker.prLoading.value).toBe(false)

    pending.resolve(listResponse('github', [{ number: 7, title: 'Stale', target_branch: 'main' }]))
    await flushPromises()

    expect(picker.prOptions.value).toEqual([])
    expect(picker.pullRequestsLoaded.value).toBe(false)
    expect(picker.prError.value).toBeNull()
  })

  it('ignores an older pull-request load that resolves after a newer repository selection', async () => {
    const prPending = [
      deferred<ReturnType<typeof listResponse>>(),
      deferred<ReturnType<typeof listResponse>>(),
    ]
    let prCall = 0
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) {
        return listResponse('github', [
          { id: 1, name: 'octo/first', default_branch: 'main' },
          { id: 2, name: 'octo/second', default_branch: 'main' },
        ])
      }
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'main', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) {
        const pending = prPending[prCall]
        prCall += 1
        return pending.promise
      }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const picker = makePicker({ goal: () => 'review_pr' })
    await picker.loadRepositories()
    picker.selectRepository('0')
    await flushPromises()
    picker.selectRepository('1')
    await flushPromises()
    expect(prCall).toBe(2)

    prPending[1].resolve(listResponse('github', [{ number: 22, title: 'Newer', target_branch: 'main' }]))
    await flushPromises()
    expect(picker.prOptions.value).toEqual([{ value: '22', label: '#22 Newer' }])

    prPending[0].resolve(listResponse('github', [{ number: 11, title: 'Older', target_branch: 'main' }]))
    await flushPromises()

    expect(picker.prOptions.value).toEqual([{ value: '22', label: '#22 Newer' }])
    expect(picker.pullRequestsLoaded.value).toBe(true)
    expect(picker.prLoading.value).toBe(false)
  })

  it('retains the selected branch ref and clears pull-request state when the goal stops using pull requests', async () => {
    const goal = ref<FirstRunGoal>('review_pr')
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [{ id: 1, name: 'octo/repo', default_branch: 'develop' }])
      if (url.endsWith('/branches')) {
        return listResponse('github', [
          { name: 'develop', commit_sha: 'a' },
          { name: 'main', commit_sha: 'b' },
        ])
      }
      if (url.endsWith('/pull-requests')) return listResponse('github', [{ number: 7, title: 'Fix', target_branch: 'main' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const picker = makePicker({ goal: () => goal.value })
    await picker.loadRepositories()
    picker.selectRepository('0')
    await flushPromises()
    expect(picker.selectedRef.value).toBe('develop')
    picker.selectPullRequest('7')
    expect(picker.selectedRef.value).toBe('main')
    expect(picker.branchManual.value).toBe(false)
    expect(picker.selectedPrNumber.value).toBe('7')

    goal.value = 'find_bug'
    await nextTick()

    expect(picker.selectedRef.value).toBe('main')
    expect(picker.branchManual.value).toBe(false)
    expect(picker.selectedPrNumber.value).toBeNull()
    expect(picker.pullRequestsLoaded.value).toBe(false)
    expect(picker.prOptions.value).toEqual([])
    expect(picker.target.value).toEqual({
      owner: 'octo',
      repository: 'repo',
      ref: 'main',
      pullRequestNumber: null,
    })
  })

  it('retains a manual branch ref when the goal stops using pull requests', async () => {
    const goal = ref<FirstRunGoal>('review_pr')
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/repositories')) return listResponse('github', [{ id: 1, name: 'octo/repo', default_branch: 'develop' }])
      if (url.endsWith('/branches')) return listResponse('github', [{ name: 'develop', commit_sha: 'a' }])
      if (url.endsWith('/pull-requests')) return listResponse('github', [{ number: 7, title: 'Fix', target_branch: 'release' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const picker = makePicker({ goal: () => goal.value })
    await picker.loadRepositories()
    picker.selectRepository('0')
    await flushPromises()
    picker.selectPullRequest('7')
    expect(picker.branchManual.value).toBe(true)
    expect(picker.manualSelectedRef.value).toBe('release')
    expect(picker.selectedRef.value).toBe('')

    goal.value = 'find_bug'
    await nextTick()

    expect(picker.branchManual.value).toBe(true)
    expect(picker.manualSelectedRef.value).toBe('release')
    expect(picker.selectedRef.value).toBe('')
    expect(picker.target.value).toEqual({
      owner: 'octo',
      repository: 'repo',
      ref: 'release',
      pullRequestNumber: null,
    })
  })
})
