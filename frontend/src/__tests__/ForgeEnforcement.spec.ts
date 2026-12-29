import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { ref } from 'vue'
import { createI18n } from 'vue-i18n'
import enUS from '../locales/en-US.js'
import ForgeEnforcementNotice from '../components/runs/ForgeEnforcementNotice.vue'
import {
  findForgeEnforcement,
  isForgeEnforcementBlock,
  mapForgeEnforcement,
  normalizeForgeConnectorType,
  useForgeEnforcement,
  type ForgeEnforcementBlock,
  type ForgeEnforcementState,
} from '../composables/useForgeEnforcement'

const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })

const CONTEXT = 'farna-control/verdict'

function enforcement(overrides: Partial<ForgeEnforcementBlock> = {}): ForgeEnforcementBlock {
  return {
    context: CONTEXT,
    branch: 'main',
    enforced: false,
    state: 'advisory',
    reason: 'not_required',
    ...overrides,
  }
}

function mountNotice(display: ReturnType<typeof mapForgeEnforcement>) {
  return mount(ForgeEnforcementNotice, {
    props: { display },
    global: { plugins: [i18n] },
  })
}

describe('ForgeEnforcement', () => {
  it('maps every connector enforcement reason to its displayed state', () => {
    const expected: Array<[string, ForgeEnforcementState]> = [
      ['required', 'enforced'],
      ['not_required', 'advisory'],
      ['status_checks_not_required', 'advisory'],
      ['branch_not_protected', 'advisory'],
      ['required_by_app_only', 'app_pinned'],
      ['protection_unreadable', 'unreadable'],
    ]

    for (const [reason, state] of expected) {
      const display = mapForgeEnforcement(enforcement({ reason, enforced: reason === 'required' }))
      expect(display?.state, reason).toBe(state)
      expect(display?.reason, reason).toBe(reason)
    }

    // Only the enforced state has no remediation; every non-enforced state does.
    expect(mapForgeEnforcement(enforcement({ reason: 'required' }))?.remediationKey).toBeNull()
    expect(mapForgeEnforcement(enforcement({ reason: 'not_required' }))?.remediationKey).not.toBeNull()
    expect(mapForgeEnforcement(enforcement({ reason: 'required_by_app_only' }))?.remediationKey).not.toBeNull()
    expect(mapForgeEnforcement(enforcement({ reason: 'protection_unreadable' }))?.remediationKey).not.toBeNull()
  })

  it('extracts the enforcement block from every connector result shape', () => {
    const block = enforcement()

    // Publish result: the block rides beside the published check.
    expect(findForgeEnforcement({ publish: { check: { context: CONTEXT, state: 'success' }, enforcement: block } })).toEqual(block)
    // Query result: the block is the single record.
    expect(findForgeEnforcement({ read: { records: [block], total: 1 } })).toEqual(block)
    // A bare block (already projected).
    expect(findForgeEnforcement({ read: block })).toEqual(block)
    // Legacy mixed envelope: the return lives under `output`.
    expect(findForgeEnforcement({ read: { output: { records: [block] } } })).toEqual(block)
    expect(findForgeEnforcement({ publish: { output: { enforcement: block } } })).toEqual(block)
    // A non-block `enforcement` value must not stop the records scan.
    expect(findForgeEnforcement({ publish: { enforcement: 'not-a-block', records: [block] } })).toEqual(block)
  })

  it('returns no enforcement state for runs that did not read branch protection', () => {
    expect(findForgeEnforcement(null)).toBeNull()
    expect(findForgeEnforcement(undefined)).toBeNull()
    expect(findForgeEnforcement([])).toBeNull()
    expect(findForgeEnforcement({})).toBeNull()
    expect(findForgeEnforcement({ node: 'plain string output' })).toBeNull()
    // The published `check` carries a context and a verdict state but no enforcement.
    expect(findForgeEnforcement({ publish: { check: { context: CONTEXT, state: 'success' } } })).toBeNull()
    // A records array with no enforcement block falls through, not a false hit.
    expect(findForgeEnforcement({ read: { records: [{ context: CONTEXT }], total: 1 } })).toBeNull()
  })

  it('returns null for an unrecognised reason instead of guessing a state', () => {
    expect(mapForgeEnforcement(enforcement({ reason: 'a_reason_this_slice_does_not_know' }))).toBeNull()
    expect(mapForgeEnforcement(null)).toBeNull()
    expect(mapForgeEnforcement(undefined)).toBeNull()
  })

  it('keeps a missing or empty branch as null and a named branch as its name', () => {
    expect(mapForgeEnforcement(enforcement({ branch: undefined }))?.branch).toBeNull()
    expect(mapForgeEnforcement(enforcement({ branch: '' }))?.branch).toBeNull()
    expect(mapForgeEnforcement(enforcement({ branch: 'release' }))?.branch).toBe('release')
  })

  it('rejects values that are not an enforcement block', () => {
    expect(isForgeEnforcementBlock(null)).toBe(false)
    expect(isForgeEnforcementBlock([])).toBe(false)
    expect(isForgeEnforcementBlock({ context: CONTEXT, reason: 'required' })).toBe(false)
    expect(isForgeEnforcementBlock({ check: { context: CONTEXT } })).toBe(false)
    expect(isForgeEnforcementBlock(enforcement())).toBe(true)
  })

  it('recomputes the displayed state when the run outputs change', () => {
    const outputs = ref<unknown>({ publish: { enforcement: enforcement({ reason: 'required', enforced: true }) } })
    const display = useForgeEnforcement(() => outputs.value)

    expect(display.value?.state).toBe('enforced')

    outputs.value = { publish: { enforcement: enforcement({ reason: 'required_by_app_only' }) } }
    expect(display.value?.state).toBe('app_pinned')
  })

  it('renders an enforced check without remediation', () => {
    const wrapper = mountNotice(mapForgeEnforcement(enforcement({ reason: 'required', enforced: true })))

    const notice = wrapper.get('[data-testid="run-detail-forge-enforcement"]')
    expect(notice.attributes('data-forge-enforcement-state')).toBe('enforced')
    expect(notice.text()).toContain('Required forge check enforced')
    expect(wrapper.find('[data-testid="run-detail-forge-enforcement-remediation"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders an advisory reason with the exact remediation and the admin caveat', () => {
    const wrapper = mountNotice(mapForgeEnforcement(enforcement({ reason: 'not_required' })))

    const notice = wrapper.get('[data-testid="run-detail-forge-enforcement"]')
    expect(notice.attributes('data-forge-enforcement-state')).toBe('advisory')
    expect(wrapper.get('[data-testid="run-detail-forge-enforcement-reason"]').text()).toContain('but not farna-control/verdict')
    const remediation = wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
    expect(remediation).toContain('Mark the farna-control/verdict status check as required')
    expect(remediation).toContain('enforce_admins')
    wrapper.unmount()
  })

  it('renders an app-pinned check as its own state never as plain advisory', () => {
    const wrapper = mountNotice(mapForgeEnforcement(enforcement({ reason: 'required_by_app_only' })))

    const notice = wrapper.get('[data-testid="run-detail-forge-enforcement"]')
    expect(notice.attributes('data-forge-enforcement-state')).toBe('app_pinned')
    expect(notice.text()).toContain('different GitHub App')
    expect(wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()).toContain('GitHub App pin')
    wrapper.unmount()
  })

  it('renders an unreadable protection read as its own state never as advisory', () => {
    const wrapper = mountNotice(mapForgeEnforcement(enforcement({ reason: 'protection_unreadable' })))

    const notice = wrapper.get('[data-testid="run-detail-forge-enforcement"]')
    expect(notice.attributes('data-forge-enforcement-state')).toBe('unreadable')
    expect(notice.text()).toContain('could not be read')
    expect(wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()).toContain('branch-protection read access')
    wrapper.unmount()
  })

  it('renders a reason without a branch name without leaking a placeholder', () => {
    const wrapper = mountNotice(mapForgeEnforcement(enforcement({ branch: undefined, reason: 'not_required' })))

    const reason = wrapper.get('[data-testid="run-detail-forge-enforcement-reason"]').text()
    expect(reason).toContain('not farna-control/verdict')
    expect(reason).not.toContain('undefined')
    expect(reason).not.toContain('null')
    wrapper.unmount()
  })

  it('renders nothing when the run carries no enforcement block', () => {
    const wrapper = mountNotice(null)

    expect(wrapper.find('[data-testid="run-detail-forge-enforcement"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('ForgeEnforcement forge-specific guidance', () => {
  const ADVISORY_REASONS = ['not_required', 'status_checks_not_required', 'branch_not_protected'] as const

  it('normalises connector_type and falls back to GitHub for absent or unknown values', () => {
    expect(normalizeForgeConnectorType(undefined)).toBe('github')
    expect(normalizeForgeConnectorType(null)).toBe('github')
    expect(normalizeForgeConnectorType('')).toBe('github')
    expect(normalizeForgeConnectorType('  ')).toBe('github')
    expect(normalizeForgeConnectorType('github')).toBe('github')
    expect(normalizeForgeConnectorType('Gitea')).toBe('gitea')
    expect(normalizeForgeConnectorType(' forgejo ')).toBe('forgejo')
    expect(normalizeForgeConnectorType('GitLab')).toBe('gitlab')
    expect(normalizeForgeConnectorType('bitbucket')).toBe('unknown')
    expect(normalizeForgeConnectorType(42)).toBe('github')

    expect(mapForgeEnforcement(enforcement())?.connectorType).toBe('github')
    expect(mapForgeEnforcement(enforcement({ connector_type: 'gitlab' }))?.connectorType).toBe('gitlab')
    expect(mapForgeEnforcement(enforcement({ connector_type: 'bitbucket' }))?.connectorType).toBe('unknown')
  })

  it('keeps the GitHub remediation when connector_type is github or omitted', () => {
    for (const connectorType of ['github', undefined] as const) {
      const overrides: Partial<ForgeEnforcementBlock> = { reason: 'not_required' }
      if (connectorType !== undefined) overrides.connector_type = connectorType
      const wrapper = mountNotice(mapForgeEnforcement(enforcement(overrides)))

      const remediation = wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
      expect(remediation).toContain('Mark the farna-control/verdict status check as required')
      expect(remediation).toContain('enforce_admins')
      wrapper.unmount()
    }
  })

  it('renders GitLab advisory guidance that never claims a plain status can be required', () => {
    for (const reason of ADVISORY_REASONS) {
      const wrapper = mountNotice(mapForgeEnforcement(enforcement({ connector_type: 'gitlab', reason })))

      const notice = wrapper.get('[data-testid="run-detail-forge-enforcement"]')
      expect(notice.attributes('data-forge-enforcement-state')).toBe('advisory')
      const remediation = wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
      expect(remediation, reason).toContain('External Status Checks')
      expect(remediation, reason).toContain('does not block merges on a plain commit status')
      expect(remediation, reason).not.toContain('GitHub App')
      expect(remediation, reason).not.toContain('enforce_admins')
      expect(remediation, reason).not.toContain('Mark the farna-control/verdict status check as required')
      expect(remediation, reason).not.toContain('Add farna-control/verdict to the required status check contexts')
      wrapper.unmount()
    }
  })

  it('describes status checks as disabled without quoting a GitHub-only label', () => {
    const wrapper = mountNotice(
      mapForgeEnforcement(enforcement({ connector_type: 'gitlab', reason: 'status_checks_not_required' })),
    )

    const reason = wrapper.get('[data-testid="run-detail-forge-enforcement-reason"]').text()
    expect(reason).toContain('required status checks are not enabled')
    expect(reason).not.toContain('Require status checks to pass')
    wrapper.unmount()
  })

  it('renders GitLab app-pinned guidance as an External Status Check', () => {
    const wrapper = mountNotice(
      mapForgeEnforcement(enforcement({ connector_type: 'gitlab', reason: 'required_by_app_only' })),
    )

    const notice = wrapper.get('[data-testid="run-detail-forge-enforcement"]')
    expect(notice.attributes('data-forge-enforcement-state')).toBe('app_pinned')
    expect(notice.text()).toContain('Required check is a GitLab External Status Check')
    const reason = wrapper.get('[data-testid="run-detail-forge-enforcement-reason"]').text()
    expect(reason).toContain('GitLab External Status Check')
    expect(reason).toContain('plain commit status cannot satisfy')
    const remediation = wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
    expect(remediation).toContain('External Status Checks')
    expect(remediation).not.toContain('GitHub App')
    expect(remediation).not.toContain('enforce_admins')
    wrapper.unmount()
  })

  it('renders Gitea and Forgejo advisory guidance without GitHub-specific wording', () => {
    const cases = [
      ['gitea', 'in Gitea'],
      ['forgejo', 'in Forgejo'],
    ] as const
    for (const [connectorType, forgeName] of cases) {
      for (const reason of ADVISORY_REASONS) {
        const wrapper = mountNotice(
          mapForgeEnforcement(enforcement({ connector_type: connectorType, reason })),
        )

        const remediation = wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
        expect(remediation, reason).toContain('farna-control/verdict')
        expect(remediation, reason).toContain('required status check contexts')
        expect(remediation, reason).toContain(forgeName)
        expect(remediation, reason).not.toContain('GitHub App')
        expect(remediation, reason).not.toContain('enforce_admins')
        expect(remediation, reason).not.toContain('bypassing is turned off')
        wrapper.unmount()
      }
    }
  })

  it('states the verified Gitea admin caveat without inventing an admin setting', () => {
    const wrapper = mountNotice(
      mapForgeEnforcement(enforcement({ connector_type: 'gitea', reason: 'not_required' })),
    )

    const remediation = wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
    expect(remediation).toContain('Repository administrators can still bypass branch protection with a force merge')
    expect(remediation).toContain('Gitea 1.22 has no setting to enforce the rule on admins')
    expect(remediation).not.toContain('apply_to_admins')
    expect(remediation).not.toContain('Apply to admins')
    expect(remediation).not.toContain('enforce_admins')
    wrapper.unmount()
  })

  it('states the verified Forgejo admin caveats with the apply_to_admins setting', () => {
    const wrapper = mountNotice(
      mapForgeEnforcement(enforcement({ connector_type: 'forgejo', reason: 'not_required' })),
    )

    const remediation = wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
    expect(remediation).toContain('Apply to admins')
    expect(remediation).toContain('apply_to_admins')
    expect(remediation).toContain('Instance administrators can still bypass branch protection')
    expect(remediation).not.toContain('enforce_admins')
    expect(remediation).not.toContain('Gitea 1.22')
    wrapper.unmount()
  })

  it('renders generic app-pinned guidance for Gitea and Forgejo', () => {
    for (const connectorType of ['gitea', 'forgejo'] as const) {
      const wrapper = mountNotice(
        mapForgeEnforcement(enforcement({ connector_type: connectorType, reason: 'required_by_app_only' })),
      )

      const notice = wrapper.get('[data-testid="run-detail-forge-enforcement"]')
      expect(notice.attributes('data-forge-enforcement-state')).toBe('app_pinned')
      expect(notice.text()).toContain('Required check cannot be satisfied by a plain status')
      const reason = wrapper.get('[data-testid="run-detail-forge-enforcement-reason"]').text()
      expect(reason).toContain('plain commit status cannot satisfy')
      const remediation = wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
      expect(remediation).toContain('cannot satisfy')
      expect(remediation).not.toContain('GitHub App')
      expect(remediation).not.toContain('enforce_admins')
      wrapper.unmount()
    }
  })

  it('renders forge-appropriate unreadable protection guidance for GitHub GitLab and Gitea', () => {
    const github = mountNotice(
      mapForgeEnforcement(enforcement({ connector_type: 'github', reason: 'protection_unreadable' })),
    )
    const githubText = github.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
    expect(githubText).toContain('admin on the repository')
    expect(githubText).toContain('enforce_admins')
    github.unmount()

    const gitlab = mountNotice(
      mapForgeEnforcement(enforcement({ connector_type: 'gitlab', reason: 'protection_unreadable' })),
    )
    const gitlabText = gitlab.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
    expect(gitlabText).toContain('External Status Checks')
    expect(gitlabText).toContain('read_api')
    expect(gitlabText).not.toContain('admin on the repository')
    expect(gitlabText).not.toContain('enforce_admins')
    gitlab.unmount()

    for (const connectorType of ['gitea', 'forgejo'] as const) {
      const generic = mountNotice(
        mapForgeEnforcement(enforcement({ connector_type: connectorType, reason: 'protection_unreadable' })),
      )
      const genericText = generic.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()
      expect(genericText).toContain('permission to read branch protection')
      expect(genericText).toContain('treat farna-control/verdict as not enforced')
      expect(genericText).not.toContain('admin on the repository')
      expect(genericText).not.toContain('enforce_admins')
      generic.unmount()
    }
  })

  it('keeps the legacy GitHub copy for an unrecognised connector_type', () => {
    const wrapper = mountNotice(
      mapForgeEnforcement(
        enforcement({ connector_type: 'bitbucket', reason: 'required_by_app_only' }),
      ),
    )

    expect(wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()).toContain('GitHub App pin')
    wrapper.unmount()
  })
})
