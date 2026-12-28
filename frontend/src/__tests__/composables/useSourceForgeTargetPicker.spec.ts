import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'

const getMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/client', () => ({
  api: { GET: (...args: unknown[]) => getMock(...args) },
}))

import { useSourceForgeTargetPicker } from '../../composables/useSourceForgeTargetPicker'

function listResponse(provider: string, items: Array<Record<string, unknown>>) {
  return { data: { provider, items, next_cursor: null, limit: 100 }, error: undefined, response: { status: 200 } }
}

function makePicker() {
  return useSourceForgeTargetPicker({
    connectorId: () => 'conn-1',
    provider: () => 'github',
    goal: () => 'find_bug',
    initialTarget: () => null,
    capabilities: () => [
      'list_repositories',
      'list_branches',
      'read_file',
      'list_files',
      'create_branch',
      'push_branch',
      'create_pull_request',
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
})
