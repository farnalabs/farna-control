import { describe, expect, it } from 'vitest'
import {
  CODE_SOURCE_PROVIDER_IDS,
  JOB_LEAST_PRIVILEGE_SCOPES,
  classifyHealthFailure,
  classifySourceError,
  goalUsesPullRequest,
  isCodeSourceProviderId,
  isForgeSelectionComplete,
  isLocalSelectionComplete,
  jobKindForGoal,
  ownerContextNoun,
  parseRepositoryItem,
  providerNeedsContextOwnerForListing,
  providerRequiresOwner,
  scopesForGoal,
} from '../../composables/onboardingSourceSelection'

describe('onboardingSourceSelection contract', () => {
  it('lists the validated code-source providers only', () => {
    expect(CODE_SOURCE_PROVIDER_IDS).toEqual(['github', 'gitlab', 'gitea', 'bitbucket', 'azure_repos'])
    expect(isCodeSourceProviderId('github')).toBe(true)
    expect(isCodeSourceProviderId('local')).toBe(false)
    expect(isCodeSourceProviderId(null)).toBe(false)
  })

  it('maps first-run goals to the shared job kinds and least-privilege scopes', () => {
    expect(jobKindForGoal('find_bug')).toBe('find-and-fix')
    expect(jobKindForGoal('review_pr')).toBe('review-a-pr')
    expect(jobKindForGoal('deliver_ticket')).toBe('deliver-a-ticket')
    expect(jobKindForGoal(null)).toBe('find-and-fix')
    expect(scopesForGoal('review_pr')).toEqual(['pr.review'])
    expect(scopesForGoal('find_bug')).toEqual(JOB_LEAST_PRIVILEGE_SCOPES['find-and-fix'])
    expect(scopesForGoal('deliver_ticket')).toEqual(JOB_LEAST_PRIVILEGE_SCOPES['deliver-a-ticket'])
    expect(JOB_LEAST_PRIVILEGE_SCOPES['find-and-fix']).toEqual([
      'repository.read',
      'contents.write',
      'branch.create',
      'commit.create',
      'push',
      'pr.create',
    ])
    expect(goalUsesPullRequest('review_pr')).toBe(true)
    expect(goalUsesPullRequest('find_bug')).toBe(false)
  })

  it('describes provider owner requirements and context nouns', () => {
    expect(providerNeedsContextOwnerForListing('bitbucket')).toBe(true)
    expect(providerNeedsContextOwnerForListing('azure_repos')).toBe(true)
    expect(providerNeedsContextOwnerForListing('github')).toBe(false)
    expect(providerRequiresOwner('gitlab')).toBe(false)
    expect(providerRequiresOwner('github')).toBe(true)
    expect(providerRequiresOwner('azure_repos')).toBe(true)
    expect(ownerContextNoun('bitbucket')).toBe('workspace')
    expect(ownerContextNoun('azure_repos')).toBe('project')
    expect(ownerContextNoun('github')).toBe('owner')
  })

  it('splits provider repository names into owner and repository', () => {
    expect(parseRepositoryItem('github', 'octo/repo', null)).toEqual({ owner: 'octo', repository: 'repo' })
    expect(parseRepositoryItem('gitea', 'team/tools', null)).toEqual({ owner: 'team', repository: 'tools' })
    expect(parseRepositoryItem('bitbucket', 'workspace/project', null)).toEqual({ owner: 'workspace', repository: 'project' })
    expect(parseRepositoryItem('gitlab', 'group/sub/project', 'ignored')).toEqual({ owner: null, repository: 'group/sub/project' })
    expect(parseRepositoryItem('azure_repos', 'repo', 'my-project')).toEqual({ owner: 'my-project', repository: 'repo' })
    expect(parseRepositoryItem('github', 'bare', 'fallback-owner')).toEqual({ owner: 'fallback-owner', repository: 'bare' })
    expect(parseRepositoryItem('github', '   ', null)).toBeNull()
    expect(parseRepositoryItem('github', null, null)).toBeNull()
  })

  it('gates completeness on owner, ref and review PR number', () => {
    const base = {
      kind: 'forge' as const,
      connectorId: 'conn-1',
      provider: 'github' as const,
      connectorTypeId: 'github',
      repository: 'repo',
      owner: 'octo',
      ref: 'main',
      pullRequestNumber: null,
    }
    expect(isForgeSelectionComplete(base, 'find_bug')).toBe(true)
    expect(isForgeSelectionComplete({ ...base, connectorId: ' ' }, 'find_bug')).toBe(false)
    expect(isForgeSelectionComplete({ ...base, repository: ' ' }, 'find_bug')).toBe(false)
    expect(isForgeSelectionComplete({ ...base, owner: null }, 'find_bug')).toBe(false)
    expect(isForgeSelectionComplete({ ...base, provider: 'gitlab', owner: null }, 'find_bug')).toBe(true)
    expect(isForgeSelectionComplete({ ...base, ref: ' ' }, 'find_bug')).toBe(false)
    expect(isForgeSelectionComplete(base, 'review_pr')).toBe(false)
    expect(isForgeSelectionComplete({ ...base, pullRequestNumber: '12' }, 'review_pr')).toBe(true)
    expect(isForgeSelectionComplete(null, 'find_bug')).toBe(false)
    expect(isLocalSelectionComplete({ kind: 'local', workspaceFolderId: 'folder-1', readOnly: false, folderName: null })).toBe(true)
    expect(isLocalSelectionComplete({ kind: 'local', workspaceFolderId: ' ', readOnly: false, folderName: null })).toBe(false)
    expect(isLocalSelectionComplete(null)).toBe(false)
  })

  it('classifies list errors into typed source errors', () => {
    expect(classifySourceError({ detail: 'rate_limited: slow down' }, 429)).toBe('rate_limited')
    expect(classifySourceError({ detail: 'missing_scope: token lacks scope' }, 403)).toBe('missing_scope')
    expect(classifySourceError({ detail: 'no_access: denied' }, 403)).toBe('missing_access')
    expect(classifySourceError({ detail: 'forbidden' }, 403)).toBe('missing_access')
    expect(classifySourceError({ detail: 'not_found: repo' }, 404)).toBe('not_found')
    expect(classifySourceError({ detail: 'unsupported_capability: nope' }, 422)).toBe('unsupported')
    expect(classifySourceError({ detail: 'validation_failed: bad input' }, 422)).toBe('invalid_input')
    expect(classifySourceError({ detail: 'provider_error: upstream' }, 502)).toBe('unreachable')
    expect(classifySourceError({ detail: 'something odd' }, 500)).toBe('unreachable')
    expect(classifySourceError({ message: 'access denied' }, undefined)).toBe('missing_access')
    expect(classifySourceError({ detail: 'missing permission' }, undefined)).toBe('missing_scope')
    expect(classifySourceError({ detail: 'unauthorized' }, 401)).toBe('invalid_credentials')
    expect(classifySourceError('mystery', undefined)).toBe('provider_error')
    expect(classifySourceError(null, undefined)).toBe('provider_error')
    expect(classifySourceError({ detail: { message: 'rate limit hit' } }, undefined)).toBe('rate_limited')
    expect(classifySourceError({ detail: { message: 7 } }, undefined)).toBe('provider_error')
    expect(classifySourceError({ code: 'missing_scope' }, undefined)).toBe('missing_scope')
    expect(classifySourceError({ code: 42 }, undefined)).toBe('provider_error')
    expect(classifySourceError({ status: 404, detail: 'gone' }, undefined)).toBe('not_found')
  })

  it('treats a connect 403 as a role refusal and keeps scope errors distinct', () => {
    expect(classifySourceError({ detail: 'Insufficient role' }, 403, 'connect')).toBe('role_refused')
    expect(classifySourceError({ detail: 'missing_scope: lacks scope' }, 403, 'connect')).toBe('missing_scope')
    expect(classifySourceError({ detail: 'no_access: denied' }, 403, 'connect')).toBe('missing_access')
    expect(classifySourceError({ detail: 'bad' }, 422, 'connect')).toBe('invalid_input')
    expect(classifySourceError({ detail: 'Cannot verify GitHub token — API call failed (401 Unauthorized)' }, 422, 'connect')).toBe('invalid_credentials')
    expect(classifySourceError({ detail: 'boom' }, 502, 'connect')).toBe('unreachable')
  })

  it('classifies health failure details into typed source errors', () => {
    expect(classifyHealthFailure(true, 'octocat')).toBeNull()
    expect(classifyHealthFailure(false, 'Missing scopes: repo')).toBe('missing_scope')
    expect(classifyHealthFailure(false, 'GitHub rate limit exhausted')).toBe('rate_limited')
    expect(classifyHealthFailure(false, 'GitHub API timeout')).toBe('unreachable')
    expect(classifyHealthFailure(false, 'Invalid or expired GitHub token (HTTP 401)')).toBe('invalid_credentials')
    expect(classifyHealthFailure(false, 'HTTP 403: forbidden')).toBe('invalid_credentials')
    expect(classifyHealthFailure(false, 'odd failure')).toBe('provider_error')
    expect(classifyHealthFailure(false, null)).toBe('provider_error')
  })
})
